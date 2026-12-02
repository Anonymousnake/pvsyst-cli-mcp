"""Layer-1 cross-field physics validation & Layer-2 non-mutating error-correction suggestions."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto.catalog.specs import VALID_CHEMISTRIES, VALID_COUPLING_TYPES, VALID_TECHNOLS


def _err(errors: list[dict[str, Any]], field: str, code: str, message: str) -> None:
    errors.append({"field": field, "code": code, "message": message})


def _warn(warnings: list[dict[str, Any]], field: str, code: str, message: str) -> None:
    warnings.append({"field": field, "code": code, "message": message})


def _suggest(
    suggestions: list[dict[str, Any]],
    *,
    field: str,
    observed: Any,
    suggested_value: Any,
    suggested_unit: str | None = None,
    reason: str,
    confidence: str = "high",
) -> None:
    item: dict[str, Any] = {
        "field": field,
        "observed": observed,
        "suggested_value": suggested_value,
        "reason": reason,
        "confidence": confidence,
    }
    if suggested_unit:
        item["suggested_unit"] = suggested_unit
    suggestions.append(item)


def _validate_pan(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    pnom = v.get("pnom_w")
    voc = v.get("voc_v")
    isc = v.get("isc_a")
    vmp = v.get("vmp_v")
    imp = v.get("imp_a")
    width = v.get("width_m")
    height = v.get("height_m")
    ncels = v.get("n_cells_s")
    ncelp = v.get("n_cells_p")

    for k in ("pnom_w", "voc_v", "isc_a", "vmp_v", "imp_a", "width_m", "height_m", "depth_m", "weight_kg", "vmax_iec_v", "vmax_ul_v"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")

    if pnom is not None and 0 < pnom < 10.0:
        _err(errors, "pnom_w", "implausible_power", f"pnom_w={pnom} W is implausibly small for a PV module")
        _suggest(suggestions, field="pnom_w", observed=pnom, suggested_value=round(pnom * 1000.0, 1),
                 suggested_unit="W", reason="Value looks like kW entered as W (e.g. 0.585 kW -> 585 W)")

    for dim_k in ("width_m", "height_m"):
        if dim_k in v and v[dim_k] > 10.0:
            _err(errors, dim_k, "implausible_dimension", f"{dim_k}={v[dim_k]} m exceeds 10 m")
            _suggest(suggestions, field=dim_k, observed=v[dim_k], suggested_value=round(v[dim_k] / 1000.0, 4),
                     suggested_unit="m", reason="Dimension > 10 m looks like millimeters entered with unit 'm'")
    if "depth_m" in v and v["depth_m"] > 0.5:
        _err(errors, "depth_m", "implausible_depth", f"depth_m={v['depth_m']} m exceeds 0.5 m")
        _suggest(suggestions, field="depth_m", observed=v["depth_m"], suggested_value=round(v["depth_m"] / 1000.0, 4),
                 suggested_unit="m", reason="Frame thickness > 0.5 m looks like millimeters entered with unit 'm'")

    if voc is not None and vmp is not None and vmp >= voc:
        _err(errors, "vmp_v", "vmp_ge_voc", f"Vmp ({vmp} V) must be strictly less than Voc ({voc} V)")
    if isc is not None and imp is not None and imp >= isc:
        _err(errors, "imp_a", "imp_ge_isc", f"Imp ({imp} A) must be strictly less than Isc ({isc} A)")

    if pnom and vmp and imp and pnom > 0:
        vi_p = vmp * imp
        rel_diff = abs(vi_p - pnom) / pnom
        metrics["vmp_x_imp_w"] = round(vi_p, 3)
        metrics["pnom_vi_deviation_pct"] = round(rel_diff * 100.0, 3)
        if rel_diff > 0.015:
            _err(
                errors, "pnom_w", "pnom_vi_mismatch",
                f"Vmp*Imp ({vi_p:.2f} W) differs from PNom ({pnom:.2f} W) by {rel_diff * 100:.2f}% (> 1.5%); "
                "check whether values were copied from different power-bin columns",
            )
            _suggest(suggestions, field="pnom_w", observed=pnom, suggested_value=round(vi_p, 1),
                     suggested_unit="W", reason="Verify datasheet power-bin column alignment between Pnom, Vmp, and Imp",
                     confidence="medium")

    if voc and isc and vmp and imp and voc > 0 and isc > 0:
        ff = (vmp * imp) / (voc * isc)
        metrics["fill_factor"] = round(ff, 4)
        if not 0.65 <= ff <= 0.89:
            _err(errors, "vmp_v", "implausible_fill_factor",
                 f"Computed Fill Factor {ff:.4f} is outside physical range [0.65, 0.89]")
        elif not 0.72 <= ff <= 0.86:
            _warn(warnings, "vmp_v", "unusual_fill_factor", f"Fill Factor {ff:.4f} is outside typical Si range [0.72, 0.86]")

    if pnom and width and height and width > 0 and height > 0 and width <= 10.0 and height <= 10.0:
        area_m2 = width * height
        eta = pnom / (area_m2 * 1000.0)
        metrics["module_area_m2"] = round(area_m2, 4)
        metrics["stc_efficiency_pct"] = round(eta * 100.0, 2)
        if not 0.10 <= eta <= 0.32:
            _err(errors, "pnom_w", "implausible_efficiency",
                 f"Computed STC efficiency {eta * 100:.2f}% (Pnom={pnom}W, area={area_m2:.3f}m2) is outside [10%, 32%]")

    if voc and ncels and ncels > 0:
        voc_cell = voc / ncels
        metrics["voc_per_cell_v"] = round(voc_cell, 4)
        if voc_cell < 0.45 and ncels % 2 == 0 and (ncelp is None or ncelp == 1):
            _err(errors, "n_cells_s", "half_cut_cell_count_trap",
                 f"Voc/NCelS = {voc_cell:.3f} V/cell is too low; a {ncels}-cell half-cut module has "
                 f"NCelS={ncels // 2} and NCelP=2")
            _suggest(suggestions, field="n_cells_s", observed=ncels, suggested_value=ncels // 2,
                     reason=f"Half-cut {ncels}-cell module splits into 2 parallel strings of {ncels // 2} series cells")
            if ncelp == 1:
                _suggest(suggestions, field="n_cells_p", observed=1, suggested_value=2,
                         reason="Half-cut twin sub-module layout uses 2 parallel strings")
        elif not 0.50 <= voc_cell <= 0.85:
            _err(errors, "n_cells_s", "implausible_cell_voc",
                 f"Voc/NCelS = {voc_cell:.3f} V/cell is outside crystalline Si range [0.50, 0.85] V")

    if "mu_voc_mv_per_c" in v:
        mu_v = v["mu_voc_mv_per_c"]
        if mu_v >= 0:
            _err(errors, "mu_voc_mv_per_c", "positive_temp_coeff", f"mu_voc_mv_per_c ({mu_v}) must be negative")
            _suggest(suggestions, field="mu_voc_mv_per_c", observed=mu_v, suggested_value=-abs(mu_v),
                     suggested_unit="mV/degC", reason="Datasheet Voc temperature coefficient is negative; minus sign likely omitted")
        elif voc and voc > 0:
            mu_v_pct = (mu_v / 1000.0) / voc * 100.0
            metrics["mu_voc_pct_per_c"] = round(mu_v_pct, 4)
            if not -0.60 <= mu_v_pct <= -0.15:
                _err(errors, "mu_voc_mv_per_c", "implausible_mu_voc",
                     f"Equivalent beta_Voc = {mu_v_pct:.3f} %/degC is outside [-0.60, -0.15] %/degC")

    if "mu_pmp_pct_per_c" in v:
        mu_p = v["mu_pmp_pct_per_c"]
        if mu_p >= 0:
            _err(errors, "mu_pmp_pct_per_c", "positive_temp_coeff", f"mu_pmp_pct_per_c ({mu_p}) must be negative")
            _suggest(suggestions, field="mu_pmp_pct_per_c", observed=mu_p, suggested_value=-abs(mu_p),
                     suggested_unit="%/degC", reason="Datasheet Pmax temperature coefficient is negative; minus sign likely omitted")
        elif -0.01 < mu_p < 0:
            _err(errors, "mu_pmp_pct_per_c", "decimal_instead_of_pct",
                 f"mu_pmp_pct_per_c={mu_p} looks like a fractional ratio instead of %/degC")
            _suggest(suggestions, field="mu_pmp_pct_per_c", observed=mu_p, suggested_value=round(mu_p * 100.0, 4),
                     suggested_unit="%/degC", reason="Looks like decimal fraction (e.g. -0.003 -> -0.30 %/degC)")
        elif not -0.75 <= mu_p <= -0.15:
            _err(errors, "mu_pmp_pct_per_c", "implausible_mu_pmp",
                 f"mu_pmp_pct_per_c={mu_p} %/degC is outside [-0.75, -0.15] %/degC")

    if "mu_isc_ma_per_c" in v:
        mu_i = v["mu_isc_ma_per_c"]
        if mu_i <= 0:
            _err(errors, "mu_isc_ma_per_c", "non_positive_mu_isc", f"mu_isc_ma_per_c ({mu_i}) must be positive")
        elif isc and isc > 0:
            mu_i_pct = (mu_i / 1000.0) / isc * 100.0
            metrics["mu_isc_pct_per_c"] = round(mu_i_pct, 4)
            if not 0.005 <= mu_i_pct <= 0.15:
                _warn(warnings, "mu_isc_ma_per_c", "unusual_mu_isc",
                      f"Equivalent alpha_Isc = {mu_i_pct:.4f} %/degC is outside typical [0.005, 0.15] %/degC")

    if "mu_voc_pct_per_c" in metrics and "mu_isc_pct_per_c" in metrics and "mu_pmp_pct_per_c" in v:
        approx_pmp = metrics["mu_voc_pct_per_c"] + metrics["mu_isc_pct_per_c"]
        if abs(v["mu_pmp_pct_per_c"] - approx_pmp) > 0.22:
            _warn(warnings, "mu_pmp_pct_per_c", "temp_coeff_inconsistency",
                  f"gamma_Pmp ({v['mu_pmp_pct_per_c']:.3f} %/C) diverges significantly from beta_Voc+alpha_Isc ({approx_pmp:.3f} %/C)")

    if "vmax_iec_v" in v and not 600.0 <= v["vmax_iec_v"] <= 2000.0:
        _err(errors, "vmax_iec_v", "implausible_vmax", f"VMaxIEC={v['vmax_iec_v']} V is outside [600, 2000] V")
    if "bifaciality_factor" in v and not 0.0 <= v["bifaciality_factor"] <= 1.0:
        _err(errors, "bifaciality_factor", "out_of_range", f"bifaciality_factor={v['bifaciality_factor']} must be in [0, 1]")
        if 1.0 < v["bifaciality_factor"] <= 100.0:
            _suggest(suggestions, field="bifaciality_factor", observed=v["bifaciality_factor"],
                     suggested_value=round(v["bifaciality_factor"] / 100.0, 4), suggested_unit="ratio",
                     reason="Percentage value supplied without '%' unit")
    if "technol" in v and v["technol"] not in VALID_TECHNOLS:
        _err(errors, "technol", "invalid_enum", f"technol must be one of {VALID_TECHNOLS}")


def _validate_ond(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    pnom = v.get("pnom_ac_kw")
    pmax = v.get("pmax_ac_kw")
    vout = v.get("vout_ac_v")
    phases = v.get("phases")
    vmin = v.get("vmpp_min_v")
    vmax = v.get("vmpp_max_v")
    vabs = v.get("vabs_max_v")
    nb_mppt = v.get("nb_mppt")
    nb_inputs = v.get("nb_inputs")
    idc_max = v.get("idc_max_a")
    emax = v.get("effic_max_pct")
    eeuro = v.get("effic_euro_pct")

    for k in ("pnom_ac_kw", "pmax_ac_kw", "vout_ac_v", "vmpp_min_v", "vmpp_max_v", "vabs_max_v", "idc_max_a", "effic_max_pct", "effic_euro_pct"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")

    if pnom is not None and pnom > 10000.0:
        _err(errors, "pnom_ac_kw", "implausible_power", f"pnom_ac_kw={pnom} kW (>10 MW) looks like W entered as kW")
        _suggest(suggestions, field="pnom_ac_kw", observed=pnom, suggested_value=round(pnom / 1000.0, 3),
                 suggested_unit="kW", reason="Power > 10,000 kW looks like watts entered with unit 'kW'")
    if pnom and pmax:
        if pmax < pnom:
            _err(errors, "pmax_ac_kw", "pmax_lt_pnom", f"Pmax_AC ({pmax} kW) cannot be less than Pnom_AC ({pnom} kW)")
        elif pmax > pnom * 1.35:
            _warn(warnings, "pmax_ac_kw", "high_overload_ratio", f"Pmax_AC / Pnom_AC = {pmax / pnom:.2f} (> 1.35)")

    if vmin and vmax and vabs:
        if not (vmin < vmax <= vabs):
            _err(errors, "vmpp_max_v", "voltage_order",
                 f"Require VMppMin ({vmin} V) < VMppMax ({vmax} V) <= VAbsMax ({vabs} V)")
        if "vnom_dc_v" in v and not (vmin <= v["vnom_dc_v"] <= vmax):
            _err(errors, "vnom_dc_v", "vnom_outside_mppt",
                 f"VNomDC ({v['vnom_dc_v']} V) must lie inside [VMppMin, VMppMax] ([{vmin}, {vmax}] V)")

    if phases is not None:
        if phases not in (1, 3):
            _err(errors, "phases", "invalid_phases", f"phases must be 1 or 3, got {phases}")
        elif vout is not None:
            if phases == 1 and not 100.0 <= vout <= 277.0:
                _err(errors, "vout_ac_v", "phase_voltage_mismatch",
                     f"Single-phase inverter AC voltage {vout} V is outside [100, 277] V")
            elif phases == 3 and not 190.0 <= vout <= 1500.0:
                _err(errors, "vout_ac_v", "phase_voltage_mismatch",
                     f"Three-phase inverter AC voltage {vout} V is outside [190, 1500] V")

    if nb_mppt is not None and nb_mppt < 1:
        _err(errors, "nb_mppt", "invalid_mppt", "nb_mppt must be >= 1")
    if nb_mppt and nb_inputs and nb_inputs < nb_mppt:
        _err(errors, "nb_inputs", "inputs_lt_mppt", f"nb_inputs ({nb_inputs}) cannot be less than nb_mppt ({nb_mppt})")

    if emax is not None:
        if 0 < emax <= 1.0:
            _err(errors, "effic_max_pct", "ratio_as_pct", f"effic_max_pct={emax} looks like a ratio instead of %")
            _suggest(suggestions, field="effic_max_pct", observed=emax, suggested_value=round(emax * 100.0, 2),
                     suggested_unit="%", reason="Efficiency <= 1.0 looks like ratio (e.g. 0.986 -> 98.6%)")
        elif not 80.0 <= emax <= 99.6:
            _err(errors, "effic_max_pct", "implausible_efficiency", f"EfficMax ({emax}%) is outside [80.0, 99.6]%")
    if eeuro is not None:
        if 0 < eeuro <= 1.0:
            _err(errors, "effic_euro_pct", "ratio_as_pct", f"effic_euro_pct={eeuro} looks like a ratio instead of %")
            _suggest(suggestions, field="effic_euro_pct", observed=eeuro, suggested_value=round(eeuro * 100.0, 2),
                     suggested_unit="%", reason="Efficiency <= 1.0 looks like ratio (e.g. 0.982 -> 98.2%)")
        elif emax and eeuro > emax:
            _err(errors, "effic_euro_pct", "euro_gt_max", f"EfficEuro ({eeuro}%) cannot exceed EfficMax ({emax}%)")
        elif emax and emax - eeuro > 5.0:
            _warn(warnings, "effic_euro_pct", "wide_efficiency_gap", f"EfficMax - EfficEuro = {emax - eeuro:.2f}% (> 5%)")

    if idc_max and vmax and pnom and nb_mppt:
        per_mppt = idc_max / nb_mppt
        metrics["idc_max_per_mppt_a"] = round(per_mppt, 3)
        max_dc_kw = (idc_max * vmax) / 1000.0
        metrics["max_dc_power_at_vmpp_max_kw"] = round(max_dc_kw, 2)
        if max_dc_kw < pnom * 0.90:
            _err(
                errors, "idc_max_a", "idc_too_low_for_pnom",
                f"Total idc_max_a ({idc_max} A) * VMppMax ({vmax} V) = {max_dc_kw:.1f} kW < 90% of Pnom ({pnom} kW); "
                "did you enter per-MPPT current instead of total DC current?",
            )
            if nb_mppt > 1 and (idc_max * nb_mppt * vmax) / 1000.0 >= pnom * 0.90:
                _suggest(
                    suggestions, field="idc_max_a", observed=idc_max,
                    suggested_value=round(idc_max * nb_mppt, 2), suggested_unit="A",
                    reason=f"Looks like per-MPPT current ({idc_max} A); total across {nb_mppt} MPPTs would be {idc_max * nb_mppt:.1f} A",
                )

    if phases and vout and pnom:
        if phases == 1:
            metrics["application_class"] = "residential_1p"
        elif vout <= 480.0:
            metrics["application_class"] = "ci_lv_400v"
        else:
            metrics["application_class"] = "utility_mv_800v"


def _validate_bess(
    v: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> None:
    coupling = v.get("coupling_type")
    chem = str(v.get("chemistry") or "").upper()
    energy = v.get("rated_energy_kwh")
    power = v.get("rated_power_kw")
    vnom = v.get("nominal_voltage_v")
    rte = v.get("round_trip_efficiency_pct")
    dod = v.get("dod_max_pct")
    cycles = v.get("cycle_life_80dod")
    ncels = v.get("n_cells_s")

    if coupling is not None and coupling not in VALID_COUPLING_TYPES:
        _err(errors, "coupling_type", "invalid_enum", f"coupling_type must be one of {VALID_COUPLING_TYPES}")
    if "chemistry" in v and chem not in VALID_CHEMISTRIES:
        _err(errors, "chemistry", "invalid_enum", f"chemistry must be one of {VALID_CHEMISTRIES}")

    for k in ("rated_energy_kwh", "rated_power_kw", "nominal_voltage_v", "dod_max_pct", "ac_voltage_v", "capacity_ah"):
        if k in v and v[k] <= 0:
            _err(errors, k, "non_positive", f"{k} must be strictly positive, got {v[k]}")

    if energy and power and energy > 0:
        c_rate = power / energy
        metrics["c_rate"] = round(c_rate, 3)
        metrics["duration_hours"] = round(energy / power, 2)
        if not 0.05 <= c_rate <= 4.0:
            _err(errors, "rated_power_kw", "implausible_c_rate",
                 f"C-rate P/E = {c_rate:.2f}C is outside [0.05C, 4.0C]; check kW/kWh units")
        elif c_rate > 1.05:
            _warn(warnings, "rated_power_kw", "high_c_rate", f"C-rate {c_rate:.2f}C exceeds typical 1C stationary BESS")

    if energy and vnom and vnom > 0:
        derived_ah = (energy * 1000.0) / vnom
        metrics["derived_capacity_ah"] = round(derived_ah, 2)
        if "capacity_ah" in v and v["capacity_ah"] > 0:
            rel_diff = abs(v["capacity_ah"] * vnom / 1000.0 - energy) / energy
            if rel_diff > 0.03:
                _err(errors, "capacity_ah", "energy_ah_mismatch",
                     f"capacity_ah*Vnom/1000 ({v['capacity_ah'] * vnom / 1000.0:.2f} kWh) differs from "
                     f"rated_energy_kwh ({energy:.2f} kWh) by {rel_diff * 100:.1f}% (> 3%)")

    if vnom and ncels and ncels > 0 and chem in VALID_CHEMISTRIES:
        v_cell = vnom / ncels
        metrics["nominal_v_per_cell"] = round(v_cell, 4)
        lo, hi = (2.8, 3.55) if chem == "LFP" else (3.2, 4.05)
        if not (lo < v_cell < hi):
            _err(errors, "n_cells_s", "cell_voltage_out_of_range",
                 f"VNom/NCellSerie ({v_cell:.3f} V/cell) is outside {chem} window ({lo}, {hi}) V")
            rec_ns = max(1, int(round(vnom / (3.2 if chem == "LFP" else 3.65))))
            _suggest(suggestions, field="n_cells_s", observed=ncels, suggested_value=rec_ns,
                     reason=f"For {chem} at {vnom} V, expected ~{rec_ns} series cells")

    if rte is not None:
        if 0 < rte <= 1.0:
            _err(errors, "round_trip_efficiency_pct", "ratio_as_pct", f"round_trip_efficiency_pct={rte} looks like a ratio")
            _suggest(suggestions, field="round_trip_efficiency_pct", observed=rte, suggested_value=round(rte * 100.0, 2),
                     suggested_unit="%", reason="RTE <= 1.0 looks like ratio (e.g. 0.88 -> 88%)")
        elif not 70.0 <= rte <= 98.0:
            _err(errors, "round_trip_efficiency_pct", "implausible_rte", f"RTE ({rte}%) is outside [70%, 98%]")
        elif coupling in ("ac_cabinet", "central_container") and rte > 93.0:
            _warn(warnings, "round_trip_efficiency_pct", "likely_dc_rte_not_ac",
                  f"AC-coupled BESS RTE {rte}% > 93%; verify this is AC-side RTE (including PCS) rather than DC-only cell RTE")

    if dod is not None and not 50.0 <= dod <= 100.0:
        _err(errors, "dod_max_pct", "implausible_dod", f"dod_max_pct ({dod}%) must be in [50%, 100%]")
    if energy and dod:
        metrics["usable_energy_kwh"] = round(energy * (dod / 100.0), 3)
    if cycles is not None and not 500 <= cycles <= 30000:
        _err(errors, "cycle_life_80dod", "implausible_cycles", f"cycle_life_80dod ({cycles}) must be in [500, 30000]")
    if "coulombic_efficiency" in v and not 0.88 <= v["coulombic_efficiency"] <= 0.99:
        _err(errors, "coulombic_efficiency", "implausible_coulombic", "coulombic_efficiency must be in [0.88, 0.99]")
    if "soh_eol" in v and not 0.50 <= v["soh_eol"] <= 0.95:
        _err(errors, "soh_eol", "implausible_soh_eol", "soh_eol must be in [0.50, 0.95]")
    if "internal_resistance_mohm" in v and "derived_capacity_ah" in metrics:
        drop_mv = (metrics["derived_capacity_ah"] / 10.0) * v["internal_resistance_mohm"]
        metrics["ir_drop_i10_mv"] = round(drop_mv, 2)
        if drop_mv > 40.0:
            _err(errors, "internal_resistance_mohm", "excessive_ir_drop",
                 f"Per-cell internal resistance {v['internal_resistance_mohm']} mOhm yields {drop_mv:.1f} mV drop at I10 (> 40 mV)")


def validate_datasheet_physics(component_type: str, values: dict[str, Any]) -> dict[str, Any]:
    """Run Layer-1 physics checks and Layer-2 non-mutating error-correction suggestions."""
    ctype = "BESS" if str(component_type or "").strip().upper() == "BTR" else str(component_type or "").strip().upper()
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}

    if ctype == "PAN":
        _validate_pan(values, errors, warnings, suggestions, metrics)
    elif ctype == "OND":
        _validate_ond(values, errors, warnings, suggestions, metrics)
    elif ctype == "BESS":
        _validate_bess(values, errors, warnings, suggestions, metrics)
    else:
        _err(errors, "component_type", "invalid_type", f"Unsupported component_type {component_type!r}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "correction_suggestions": suggestions,
        "derived_metrics": metrics,
    }
